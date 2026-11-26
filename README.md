# 港务耗油核查 · 最少换班翻转分析

Flask + SQLite 的内网审计小工具：上传按时间排列、**最多 14 班**的 CSV 班报（每班含“现用 / 备选”两份**整份**日志，各自填报整数升的加注量与耗油量），录入实测期初/期末存量、舱容量、耗油限额。系统：

1. 按“上班末存量 + 加注量 − 耗油量”逐班续算，检查现用账是否闭合（班末存量不得越出 `[0, 舱容量]`，期末必须恰好等于实测期末存量）；
2. **现用账不闭合则不作超额比较、不做翻转搜索**，只列出越界 / 期末差异；
3. 现用账闭合时，结论口径为 `总耗油 > 限额 → 超额`，否则（含恰好相等）为未超额；
4. 枚举全部 `2^N`（`N≤14`，最多 16384）种“整份二选一”选单，只保留闭合账，找出使结论翻转且**换单数最少**的一套，列出所换班次、翻转后总耗油与逐班存量轨迹；找不到会明确说明；
5. 网页可把现用班报标记为“已核实”（SQLite 留痕，可撤销，撤销也记录时间）；已核实班次在所有方案中强制使用现用；
6. 历史方案入库；核实后，任何使用了这些班次备选的旧方案立即标记 **“已不可用”** 并列出冲突班次，不再作为可用方案展示；仍可用的旧方案会另外标注是否仍是当前最少换班最优解。

---

## 一、用 Docker Compose 启动

```bash
docker compose up --build
```

启动后访问：

- <http://localhost:8000>
- <http://localhost:5000>（同样映射到容器 8000，照顾使用 Flask 默认端口习惯的检查方）

SQLite 数据库保存在命名卷 `audit-data` 的 `/data/audit.db`，容器内 `AUDIT_DB=/data/audit.db`。`docker-compose.yml` 自带 `/healthz` 健康检查。

> 若 8000/5000 被占用，改 `docker-compose.yml` 的 `ports` 左侧宿主机端口即可。

### 不用 Docker 的本地试跑

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

# 方式 A：gunicorn（与镜像内命令一致）
AUDIT_DB=./data/audit.db gunicorn -b 127.0.0.1:8000 wsgi:app

# 方式 B：Flask 自带服务器
python wsgi.py            # 监听 0.0.0.0:8000
# 或 flask --app app run --port 5000
```

跑测试：

```bash
.venv/bin/python -m pytest tests/ -q
```

---

## 二、30 秒试用路径（网页自带示例）

首页右侧“② 没有数据？先试这份班报” → **“一键载入并试跑”**，参数会自动填好：

- 期初 1000 L、期末 720 L、舱容 2000 L、限额 1650 L。

这份 5 班示例是专门设计的，演示效果：

| 操作 | 结果 |
| --- | --- |
| 载入后 | 现用账闭合；总耗油 **1780 L > 1650 L**，结论“耗油超额” |
| 点“枚举全部 32 种选单…” | **至少换 1 张：第 3 班 → 备选**；总耗油降到 **1630 L ≤ 1650 L**，结论翻转为“未超额” |
| 在第 3 班行点“标记已核实”（暂不重新搜索） | 旧方案 #1 立即显示灰色 **“已不可用”**，并注明“第 3 班现用班报已核实……” |
| 再次搜索 | 第 3 班被强制现用，新的最少方案为 **换 2 张：第 1、4 班**，总耗油同样为 1630 L；新方案标“当前可用·仍是最少换班最优解”，旧 #1 仍标“已不可用” |
| 再核实第 1 班后搜索 | 明确显示 **“找不到结论相反的闭合账”**；方案 #1、#2 均为“已不可用” |

另有“**现用账不闭合示例（4 班）**”一键载入：第 2 班现用班末存量 950 L 超过舱容量 800 L，页面只给不闭合诊断并写明“按规则不作比较”。

首页和导航栏都可下载 `sample_shifts.csv`（即 `app/assets/sample_shifts.csv`）。

---

## 三、CSV 格式

推荐 UTF-8（带 BOM 也可），每行一班、**按时间先后排列**，最多 14 行数据：

```csv
班次,时间,现用加注量,现用耗油量,备选加注量,备选耗油量
1,08:00,400,300,250,250
2,12:00,200,400,200,420
...
```

- 四个油量值都必须是**非负整数升**（小数、空值、负数会报具体行号错误）；
- `班次`、`时间` 列可选，仅用于展示；行顺序即时间顺序，程序不重新排序；
- 表头做了常见别名兼容：`cur_refuel/cur_consume/alt_refuel/alt_consume`、`current_* / active_* / alternative_*` 等中英文写法；
- 也兼容“现用/备选”长表（`班次,日志类型,加注量,耗油量`，每班两行）以及 4/5/6 列无表头位置兜底；
- 中文 Windows 导出的 GB18030/GBK 文件可自动解码。

---

## 四、核查口径与算法

对班次 `i=1..N`，设期初存量 `S0`，第 `i` 班整份选择 `x_i∈{现用,备选}`，对应加注 `R_i(x_i)`、耗油 `C_i(x_i)`：

```
S_i = S_{i-1} + R_i(x_i) − C_i(x_i)
闭合 ⇔ 对所有 i：0 ≤ S_i ≤ 舱容量，且 S_N = 实测期末存量
```

- 越下界报“小于 0”，越上界报“超过舱容量”，逐班列出；
- 期末不等时给出计算值 / 实测值 / 差值；
- 最优方案选择键为 `(换单数, 所换班次编号元组字典序)`，因此结果稳定可复现；同换单数的并列方案数也会展示；
- 已核实班次对应 bit 在枚举前直接屏蔽；
- 全部组合仅 `2^14=16384`，无需第三方求解器；整数参数走 `int` 快速运算，非整数参数用 `Decimal` 精确比较。14 班满配单次搜索实测约 **0.2 s**。

---

## 五、页面路由与 JSON API

页面（服务端渲染，无外部 CDN 依赖）：

| 方法 & 路径 | 作用 |
| --- | --- |
| `GET /` | 新建核查（参数 + 文件/粘贴文本）、示例、历史列表 |
| `POST /cases` | 上传 CSV 创建核查（表单） |
| `POST /cases/demo/<sample\|unclosed>` | 一键载入内置示例 |
| `GET /cases/<id>` | 核查详情：闭合检查、基准结论、班报/核实、搜索、旧方案 |
| `POST /cases/<id>/verify` | 标记/撤销核实（表单字段 `pos` 为 0 基序号，`action=verify\|unverify`） |
| `POST /cases/<id>/search` | 按当前核实状态搜索并保存方案 |
| `POST /cases/<id>/delete` | 删除核查 |
| `GET /samples/<key>.csv` | 下载示例 CSV |
| `GET /healthz` | 健康检查 |

JSON API：

```bash
# 无状态核算（不落库）；verified 为 1 基班次号
curl -s -X POST http://localhost:8000/api/analyze \
  -H 'Content-Type: application/json' \
  -d '{"initial_stock":1000,"final_stock":720,"capacity":2000,
       "fuel_limit":1650,"verified":[3],
       "csv_text":"班次,现用加注量,现用耗油量,备选加注量,备选耗油量\n..."}'

# 也可直接传结构化 shifts:
# {"initial_stock":..., "shifts":[{"cur_refuel":..,"cur_consume":..,
#   "alt_refuel":..,"alt_consume":..}], ...}
```

```text
GET  /api/cases
POST /api/cases                      # multipart：四参数 + csv_file；或 JSON csv_text/shifts
GET  /api/cases/<id>                 # 基准、当前最优、全部旧方案及 usability
POST /api/cases/<id>/verify          # JSON {"shift_no":3,"verified":true}
POST /api/cases/<id>/search
```

旧方案的可用性字段：`plans[].usability = {usable, conflicts, conflict_shift_nos}`；
`usable=false` 即“用了已核实班次的备选，不可继续显示为可用”。

---

## 六、代码结构与存储

```text
.
├── Dockerfile
├── docker-compose.yml
├── requirements.txt
├── wsgi.py                     # gunicorn wsgi:app 入口
├── app/
│   ├── __init__.py             # create_app()、模块级 app、过滤器、建库
│   ├── core.py                 # CSV 解析、闭合核算、最少换班枚举（纯逻辑）
│   ├── storage.py              # sqlite3：cases/shifts/verifications/plans
│   ├── routes.py               # 页面 + JSON API
│   ├── sample_data.py
│   ├── assets/                 # 两份内置 CSV
│   ├── templates/              # base/index/case_detail
│   └── static/style.css
└── tests/                      # 25 个 pytest 用例（核心 + Flask 端到端）
```

SQLite 表：

- `cases`：四个参数、原始文件名、最近一次搜索状态/结果 JSON；
- `shifts`：按 `pos` 保存每班现用/备选四个整数；
- `verifications`：核实记录，重复核实 upsert，撤销写 `revoked_at`（保留留痕）；
- `plans`：每次找到的方案（换班列表、总耗油、结论、完整结果 JSON），相同换班集合去重。

---

## 七、交付前核对与实测结果

**核对方式**：通读全部改动、`python -m compileall app wsgi.py`、跑 pytest、用与镜像相同的 gunicorn 命令起真实 HTTP 服务并用 curl 走完整网页/API 流程。

**实测环境**：Linux x86_64，Python 3.11.2，Flask 3.1.3，gunicorn 27.0.1，pytest 9.2.0（沙箱内无系统 pip，使用 `python -m venv --without-pip` + get-pip 引导的 `/workspace/.venv`；该目录不进镜像、已被 `.gitignore` 忽略）。

1. **单元/端到端测试：`25 passed`**（`pytest tests/ -v` 全绿，约 1.3 s），覆盖：
   - 示例数据基准闭合、1780 L 超额、最优解第 3 班 / 1630 L；
   - 核实第 3 班后最优变为第 1、4 班；再核实第 1 班后找不到方案；
   - 期末不符、班末存量 <0 / 超舱容；现用账不闭合时 `comparable=false`；
   - 超过 14 班拒绝；非整数升报错并带行号；英文表头、无表头位置兜底、长表、“班别”表头不误判；
   - 反方向翻转（未超额 → 超额）；14 班满配可接受且搜索 <5 s；
   - Flask 页面、示例下载、multipart 上传、`/api/analyze`、核实后旧方案 `usability.usable=false` 等完整流程。
2. **真实 gunicorn + 临时 SQLite 的 curl 黑盒走查**（2 worker）：
   - `GET /healthz → 200`，首页与 `/static/style.css → 200`；
   - 一键载入示例：页面出现“现用账闭合 ✓”“耗油超额”“1,780”；
   - 网页搜索：“至少换 **1** 张”“第 3 班 → 备选”“1,630”；
   - 核实第 3 班后未重新搜索：页面出现“已不可用”徽章与“失效原因：第 3 班……”；
   - 再搜索：“至少换 **2** 张”“第 1 班 → 备选”“第 4 班 → 备选”，新方案带“仍是最少换班最优解”；
   - 再核实第 1 班并搜索：出现“找不到结论相反的闭合账”；
   - API 断言：首次 `swap_shift_nos=[3]`；核实后旧 plan `usability.usable=false / conflict_shift_nos=[3]`；再搜索 `[1,4]`；再核实第 1 班 `found=false`；
   - 15 班 CSV 经 API 返回 `400 最多允许 14 个班，当前解析到 15 个班`；
   - 不闭合示例：页面出现“现用账不闭合 —— 按规则不作比较”，API `comparable=false, reason_code=baseline_not_closed`；
   - GB18030 编码 CSV multipart 上传成功；英文表头 `/api/analyze` 正常；未知 case / sample 返回 404；gunicorn 错误日志无 traceback。
3. **性能**：14 班满配全枚举平均约 **0.20 s/次**（本机），详情页常规响应几十毫秒。
4. `docker-compose.yml` 已用 PyYAML 解析校验；Dockerfile 基于 `python:3.11-slim` + `pip install -r requirements.txt` + gunicorn `wsgi:app`，与本地实测命令一致。

---

## 八、未完成项 / 限制（如实说明）

1. **本交付沙箱内没有 docker / dockerd / podman，也没有 `/var/run/docker.sock`**，因此 **未能在本机实际执行 `docker compose up --build`**；GitHub 上的 compose 插件二进制下载在沙箱网络中两次中断，也没能跑成 `docker compose config` 的官方 schema 校验。已完成的替代验证是：YAML 解析通过、Dockerfile 命令与已实测的 gunicorn 启动方式一致、依赖在 Python 3.11 虚拟环境中全部安装并测试通过。首次在有 Docker 的环境构建时仍建议人工跑一次 `docker compose up --build`。
2. 环境中没有无头浏览器，未做截图像素级视觉核对；页面正确性通过 Flask 测试客户端断言与真实 HTTP 抓取的关键文案/徽章 grep 验证。
3. 按任务范围未做登录鉴权、多租户与 CSRF 防护；SECRET_KEY 在 compose 中给了默认值，正式内网部署请通过环境变量覆盖，并置于反向代理/鉴权之后。
4. CSV 没有官方固定 schema，解析器按题目语义做了常见中英文/长表/位置兜底；若审计方实际模板表头非常特殊，可能需要在 `app/core.py` 的别名表中增补列名。
5. 搜索为精确暴力枚举（14 班内瞬时完成）；若将来放宽班数上限，需要改为带约束的动态规划/搜索算法。
6. 核实“撤销”会保留 `verifications` 行并写 `revoked_at`，页面只展示当前有效核实状态；暂无独立的审计时间线页面（数据已留存，可直接查库）。

---

## 九、并发去重与原子保存修复复核

针对“两个窗口同时搜索同一航次会写出两条相同换班方案”“保存第二步报错时多出孤儿方案、最近搜索未更新”的修复（仅改 `app/storage.py`、`app/routes.py`，枚举规则与 `core.plan_usability` 失效判断未动）：

- 网页 `POST /cases/<id>/search` 与 `POST /api/cases/<id>/search` 统一走 `storage.save_search_result()`：
  `BEGIN IMMEDIATE` 取 SQLite 写锁 → 锁内按航次 + 换班集合复查（`ORDER BY id DESC LIMIT 1`）→ 无则插入 →
  同事务更新 `cases.last_*` → 一起提交；任一步失败整体回滚，不留下本次方案。
- 并发保证跨进程：gunicorn 为 2 worker，进程内另有按 `case_id` 的 `threading.Lock` 减少竞争，
  真正的串行化由 `BEGIN IMMEDIATE` + `busy_timeout=5000` 完成；第二个请求拿锁后复查并沿用第一条方案的编号，
  因此 API 成功响应里的 `plan_id` 相同、`plans` 表只有一行。
- 旧库不迁移、不去重、不改自增编号；同组已有多条时沿用 `id` 最大的一条。
  `find_plan_by_swaps` 额外解析 `swaps_json` 比对，兼容旧记录的 JSON 空格/顺序差异。
- 枚举在事务之外完成，期间不持写锁；并开启 WAL，避免读连接阻塞其他航次保存。
- 实测（Python 3.11.2 / Flask 3.1.3 / gunicorn 27.0.1）：
  - 原有 `tests/` **25 passed**；另写临时并发用例：16 线程同时首搜 → 1 行方案、16 个响应同一 `plan_id`；
    6 线程并发网页搜索 → 全部 302 且仅 1 行；直接 8 线程调 `add_plan` 同样 1 行；
  - monkeypatch `save_search_state` 抛错（TESTING 抛出或非 TESTING 返回 500）后，方案数为 0、
    `last_plan_id/last_searched_at` 保持原状；已有历史方案时第二次保存失败不会改动旧 `last_plan_id`；
  - gunicorn 2 worker 真进程 + 故意放慢方案查询 0.25 s 放大竞争：修复版 12 个并行请求 `plan_id` 全为 1、仅 1 行；
    同法跑修复前基线可稳定复现 `plan_id ∈ {1,2}`、2 行重复方案；
  - A 航次停在枚举中时，B 航次搜索保存约 0.01 s 成功；
  - 真实 gunicorn + curl 走查内置 sample：闭合/1,780 L、网页搜索“第 3 班”、核实第 3 班后出 #2 `[1,4]`、
    旧 #1 “已不可用”、再核实第 1 班后 `found=false`，均与旧行为一致。
- 仍未能在本沙箱执行 `docker compose up --build`（无 docker/podman 二进制、无 socket、`CapEff=0`）；
  已用镜像同款命令 `gunicorn --bind 0.0.0.0:8000 --workers 2 --timeout 60 wsgi:app` 完成等效实测，
  `docker-compose.yml` 通过 YAML 解析校验。
