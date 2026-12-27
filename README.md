# 采编智能体 · Redbook Auto Agent

在 Windows 本机用一句话安排选题、写稿、配图和审查。可以只生成本地稿，也可以使用专用浏览器保存到小红书创作者中心的草稿箱。**保存草稿不等于公开发布。**

此版本在 **D 组** 基础上修复了托管补稿和数字核验。下方 D 组成绩是历史基线，不是当前版本的实测。首次安装请看[首次部署](#首次部署)，已配置的电脑直接从下方开始。前端使用 React 和 Vite，后端使用 FastAPI、LangChain `create_agent` 和 LangGraph，PostgreSQL 与 pgvector 保存对话、执行记录和知识库。内置工具位于 `tools/redbook_tools`，不依赖另一个[工作流仓库](https://github.com/bty3052771076-tech/auto_redbook)。

## 快速使用

1. 按下文配置模型。使用 D 组时先启动 CC Switch，确认本机 Codex 订阅路由可用。只做本地稿不需要登录小红书。
2. 双击 [Start-Agent.cmd](Start-Agent.cmd)，保留终端窗口。脚本启动项目 PostgreSQL 和后端。打开 [对话任务](http://127.0.0.1:8786/#chat)，端口以终端输出为准。
3. 进入 **连接与模型 → 默认角色**，确认主控、写稿和生图的绑定。更改后新建对话，旧轮次仍沿用已保存的模型配置。
4. 在 **对话任务** 中选择下面一条指令发送。以 `完全托管：` 开头；不要把“仅保留本地”和“存入平台草稿箱”写在同一条指令里。

**仅在本地生成，D 组原始测试指令：**

> 完全托管：生成10条每日新闻，用本轮材料，优先重要、新鲜且不重复的事件，逐篇配图并审查，仅保留本地，不要上传、不要公开发布，不同步账号。

**日常使用：10 篇独立新闻 v1 + 1 份 AI 讯息 v2，存草稿，不公开发布。**

> 完全托管：生成今日10条每日新闻v1和1份每日AI讯息v2，逐篇配图并审查，保存到小红书创作者中心草稿箱，不公开发布。

这条指令在同一对话里并行启动新闻检索与 AI 讯息。两边分别核验和记录进度，保存草稿时共用一条串行队列。快报补源后材料仍不足时，已合格的新闻照常保存，任务标为部分完成；在「工具与产物」查看回执和缺口。指定选题、执行顺序或同步账号时，由主控按你的具体要求编排，不强行套用并行顺序。

**新版合集（可选）**：更新依赖后重启智能体，在「对话任务」新建对话，输入：

> 完全托管：生成今日每日新闻v2和每日AI讯息v2，各一份，仅保留本地，不上传。

| 关键词 | 每份草稿 | 素材与检查 |
| --- | --- | --- |
| 每日新闻v2 | 一份十图，十件事，头条一条短评 | 中新网、新华网、BBC、卫报、France 24、IT之家、36氪、钛媒体多源筛选，含国家或国际大事。正文目录标注出处，插画与新闻文字分区排版。 |
| 每日AI讯息v2 | 一份四图，正文最多 800 字 | Reset 快报只收录可核实的近期福利，四家和其他平台没有就写“无”。模型发布至少三条，大厂优先、研究机构在后。三篇论文，精读附 arXiv 原图。无需生图。 |

省略 v2 仍使用原栏目。每日 AI 讯息 v2 每次都并行检查 Anthropic 新闻页、OpenAI 和 Google 官方 RSS 与公告正文，优先收录北京时间今天和昨天的厂商发布。同一公告发布多款模型时逐款核对原句，项目内首次限定开放须注明对象。官方与索引材料不足时，再核对 Hugging Face 模型卡、权重提交和同名仓库，衍生模型和适配器单独标明。

Reset 快报检查限时额度提升、赠额等福利。“无”表示截至草稿时间未核实到新活动，不代表所有账户都没有权益。论文依次查 Hugging Face Daily Papers、往期榜单和 arXiv，按原始提交时间限制在近 14 天内，保留英文原题和真实架构图。排版需要微软雅黑或 Noto Sans CJK；四枚厂商图标来自 [Lobe Icons](https://github.com/lobehub/lobe-icons)，随附[许可](backend/assets/edition/LICENSE.txt)。

开始前在 **项目专用浏览器** 登录正确的账号，再关闭占用同一 profile 的手动窗口，确认所需工具已启用。平台写入串行执行，以回读确认数为准；遇到保存结果不确定，先核查已有草稿，避免重复提交。刷新页面不会终止任务。

**完全托管不会中途申请权限。** 需要参考账号数据时，在指令中写“根据账号读者偏好选择新闻”，允许本批次同步一次（最多 100 条）；写“不同步账号”则跳过。没有授权的可选操作会跳过，禁用的能力不会自动开启。仅在原任务范围内补稿，已确认平台回执的稿件不重传。

托管每日新闻按尚缺篇数和可核验的独立材料补位，不再按“目标篇数 × 2”停止写稿。成稿修复失败后换材料，余量不足时按原检索条件补搜。数字仍须有原文支持。连续没有交付进展或遇到无法安全继续的错误时，保留产物并报告原因。

> **端口被占用或保留？** 在项目目录的 PowerShell 中执行以下命令，随后打开 [18786 对话页](http://127.0.0.1:18786/#chat)。

```powershell
$env:REDBOOK_AGENT_PORT = '18786'
.\Start-Agent.cmd
```

## 模型配置

![默认角色和项目专用浏览器的位置](docs/images/readme-models.png)

> **框 1：默认角色。** 截图是入口示例，D 组按下表填写。**框 2：专用浏览器。** 此处管理平台登录，与工作台所在的浏览器分开。

| 项目 | D 组设置 |
| --- | --- |
| 主控、写稿 | 同一订阅连接，协议选 CC Switch / ChatGPT 订阅，模型 ID 为 `gpt-6-luna` |
| 图片 | CC Switch / ChatGPT 订阅，`gpt-image-2`，单路生图 |
| 图片评分 | 对话模式仅供参考；仍要求图片存在并完成稿件审查 |
| 原文预读 | 只预读允许的来源；剩余名额加同等数量备用，备用上限 4 篇。10 条任务最多预读 14 篇 |
| 材料复用 | 同一会话、命名空间、执行和 URL 匹配时，合格原文最多复用 30 分钟；正式写稿仍核验日期、重复与证据 |

在运行区的 `.env.gui` 设置以下非密钥参数。端口按实际本地代理配置填写。CC Switch 需使用已登录的官方 ChatGPT 订阅路由，关闭自动供应商故障转移；本项目不代为切换账号或启用按量付费回退。

```dotenv
CCSWITCH_IMAGE_ENABLED=1
CCSWITCH_IMAGE_BASE_URL=http://127.0.0.1:15721
CCSWITCH_IMAGE_CONCURRENCY=1
```

也可以在“连接与模型”添加其他供应商并绑定已适配的模型。单在消息里写模型名不会更改绑定。替换模型后需要重新验证工具调用、结构化输出、超时、长度和图片能力，不能沿用 D 组的成绩。

## 功能

| 入口 | 用途 |
| --- | --- |
| 对话任务 | 完全托管、多轮沟通、进度与工具记录、暂停和取消 |
| 人工计划 | 本地规则识别、可选大模型校准、修改数量和选题偏好、确认执行 |
| 每日新闻 | 多源选题、事件查重、正文、评价、AI 配图与审查 |
| 每日 AI 讯息 | 汇总近期可核验的厂商和模型动态，去重，平台正文最多 800 字符 |
| 每日我去、AI 鸡蛋、全球事件关注图 | 反常新闻、福利与双图编辑、按来源和地理信息生成地图；部分功能需要额外素材和服务 |
| 草稿审查、运行记录 | 核对版本、来源、图片、失败阶段和平台回执 |
| 能力中心、信源健康 | 管理工具、MCP、技能、记忆和知识库，检查信源配置与可用性 |

<details>
<summary>查看人工计划、交付进度和能力中心示意图</summary>

![人工计划识别与确认](docs/images/readme-chat.png)

> **框 1、2：** 输入需求，核对识别结果。下图为人工计划，不是完全托管的必经步骤。

![编辑计划](docs/images/readme-plan-editor.png)

> 核对数量、检索词、偏好和补充要求。口语、否定和排除条件可能漏识别，校准后仍需检查。

![进度与交付计数](docs/images/readme-progress.png)

> 本地生成、审查通过、平台保存、平台回读是不同状态，不能相加。

![能力中心](docs/images/readme-capabilities.png)

> 工具登记、可用状态与本次操作权限分开管理。数据库已连接不表示所有工具均可调用。

</details>

## D 组实测

2026-12-12，使用上面的本地指令和独立 PostgreSQL 测试库。一次执行，10 个不同事件，未人工补位，未同步账号、未上传、未公开发布。

| 指标 | 原始记录 |
| --- | ---: |
| 第 10 篇正文完成 | 692.252 秒 |
| 第 10 张配图完成 | 792.288 秒 |
| 第 10 份图文通过同版本审查 | 799.576 秒（约 13 分 20 秒） |
| 对话返回 | 835.916 秒（约 13 分 56 秒） |
| 严格执行稳定性 | 75 / 85 |
| 整批质量 | 90 / 100 |

- 写稿动作 17 次，10 成功、7 失败；其中数字核验 5 次、材料不足 1 次、标题过长 1 次。10 次配图、10 次审查成功。一次指令不代表每篇一次写成。
- 稳定性：完整交付 40 分、单次执行无人工补位 25 分、按事件首稿首图通过 5/10 得 10 分。未测试平台写入，不给另外 15 分。这不是长期成功率。
- 质量：每篇按事实 40、完整性 20、时效 15、图文 10 复评。逐篇得分为 78、76、77、75、82、71、77、77、76、81，平均 77；加去重与多样性 13 分，共 90 分。部分事件仅有标题和摘要，仍存在遗漏条件、范围偏差或配图易误读的问题。

**复测边界：** 这些是单批历史观测值，不是硬性质量门槛或耗时承诺。新一轮会受实时信源、账户历史、模型版本、网络及排队影响。加 AI 讯息或保存平台草稿属于不同任务。私有新闻原文、模型响应、图片、运行日志和账号数据不随代码发布。

### 校验历史 D 组版本

下面的指纹仅适用于标签 `news-d-20261212`。后续修复会改变源码指纹，不能用该指纹验收新版。

在仓库根目录用 PowerShell 执行。按路径排序，对 199 个 Python 源文件统一 LF 换行后计算指纹，避免 Windows 的 Git 换行转换造成误报。运行区如有 `config/news_sources.json`，它优先于内置表，复测时也应核对。

```powershell
@'
from hashlib import sha256
from pathlib import Path

def digest(path):
    return sha256(Path(path).read_bytes().replace(b'\r\n', b'\n')).digest()

files = sorted(p.as_posix() for folder in ('backend', 'tools/redbook_tools/src')
               for p in Path(folder).rglob('*.py'))
tree = sha256()
for name in files:
    tree.update(name.encode() + b'\0' + digest(name))
assert len(files) == 199 and tree.hexdigest() == '9099b3d3fad3a9bd3b48609d544375b926cbd075f392ffebc1caa1a90673f9c1'
assert digest('tools/redbook_tools/config/news_sources.json').hex() == '8db3aad0a9cd90c0b8065e5432aacbf93ad3ef745e0aec8d926bd87760a029e3'
print('D: 199 source files and built-in registry verified')
'@ | python -
```

## 首次部署

当前启动和数据库脚本面向 E 盘 Windows。需要 Python 3.10+、Chrome、Git，以及满足本仓库 Vite 要求的 Node.js（`^20.19.0 || >=22.12.0`）。PowerShell 中使用 `npm.cmd` 可避免 `npm.ps1` 执行策略拦截。

```powershell
Set-Location E:\AI\codex
git clone https://github.com/bty3052771076-tech/redbook_auto_agent.git redbook_agent
Set-Location redbook_agent
$env:PIP_CACHE_DIR="$PWD\.pip-cache"
$env:PLAYWRIGHT_BROWSERS_PATH="$PWD\.playwright-browsers"
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
powershell -NoProfile -ExecutionPolicy Bypass -File .\scripts\setup_dialogue.ps1
npm.cmd --prefix frontend ci --cache "$PWD\.npm-cache"
npm.cmd --prefix frontend run build
```

**准备 PostgreSQL 和运行区：** 仓库没有分发数据库二进制。准备兼容的 PostgreSQL Windows 二进制及 pgvector 扩展，按当前脚本路径放置：

```text
E:\AI\codex\redbook_agent\
  backend\  frontend\  tools\redbook_tools\      源码与领域工具
  tools\postgresql\18.6\pgsql\                日常管理使用的数据库二进制
E:\AI\codex\redbook_runtime\
  data\runtime\postgresql\initialize.ps1       从 deployment/postgresql 复制
  data\runtime\postgresql\manage.ps1
  data\runtime\postgresql\18.6\pgsql\         初始化脚本使用的二进制
  data\knowledge\postgresql-local\            数据库及本地凭据
  data\browser\chrome-profile\                专用浏览器登录态
  data\posts\  data\runs\  data\models\       稿件、检查点、模型缓存
  assets\wool\                               候选图、参考原图、人设图
  .env.gui                                    本人密钥与本机设置
```

仅在全新运行区执行初始化；已有数据库不能重新初始化。初始化脚本拒绝覆盖已有数据与凭据，默认数据库端口 5433。

```powershell
$runtime='E:\AI\codex\redbook_runtime'
New-Item -ItemType Directory -Path "$runtime\data\runtime\postgresql" -Force
Copy-Item deployment\postgresql\*.ps1 "$runtime\data\runtime\postgresql\"
# 先按上表准备二进制和 pgvector，再初始化。
powershell -NoProfile -ExecutionPolicy Bypass -File "$runtime\data\runtime\postgresql\initialize.ps1"
$env:REDBOOK_RUNTIME_ROOT=$runtime
$env:KNOWLEDGE_DB_CREDENTIALS="$runtime\data\knowledge\postgresql-local\connection.json"
$env:KNOWLEDGE_EMBEDDING_CACHE="$runtime\data\models\fastembed"
.\.venv\Scripts\python.exe -c "from src.knowledge.store import KnowledgeStore; KnowledgeStore.from_env().ensure_schema()"
.\Start-Agent.cmd
```

仅检查已有对话依赖时，给 `setup_dialogue.ps1` 加上 `-CheckOnly`。首次索引需下载本地多语言嵌入模型 `paraphrase-multilingual-MiniLM-L12-v2`，缓存放 E 盘；不降级成无数据库运行。在界面填写本人的供应商凭据和完成 profile 登录。OpenCodex 生图连接、参考图库、World Monitor 地图资源、可选 RSSHub/AIHOT 需另外准备；`scripts/provision_local_tools.ps1` 只能复制本机已有工具，不会替新机器安装它们。第三方本地副本在 `tools/`，数据留在原运行区。

日常用 `Start-Agent.cmd` 启动；数据库管理/备份见 `scripts/manage_postgresql.ps1`。更新前让任务结束或安全暂停，再重启载入新代码。不要覆盖 `.env.gui`、运行区、数据库和 profile。

## 测试与排错

先启动 PostgreSQL。测试会创建临时数据库；请在项目根目录的独立 PowerShell 窗口执行。对话 worker 启动时会自动加载私有依赖，直接运行 pytest 则需要显式设置相同的搜索路径。

```powershell
$env:PYTHONPATH="$PWD\data\assistant-python;$PWD;$PWD\tools\redbook_tools"
.\.venv\Scripts\python.exe -m pytest -q tests
Push-Location tools\redbook_tools
..\..\.venv\Scripts\python.exe -m pytest -q tests
Pop-Location
npm.cmd --prefix frontend run build
```

| 现象 | 处理 |
| --- | --- |
| 无法导入 `ExecutionInfo` 或 `create_agent` | 检查私有依赖和上面的 `PYTHONPATH`，不要直接升级共享环境 |
| 生成被阻塞 | 查看当前工具、模型绑定、授权、订阅登录和信源健康；不要把连接失败误当成没有新闻 |
| 新闻材料不足或 AI 讯息无近期更新 | 核对日期、原文可达性和去重结果。没有可靠材料时不要用过期消息补数 |
| 没有新增平台草稿 | 先核对是否使用本地指令，再检查专用浏览器账号、保存回执和平台回读；未知结果不重复写入 |

## 本地数据与提交范围

只提交源代码、测试、部署脚本和经过检查的文档。运行区应放在仓库外。不要把 API Key、订阅登录、模型注册表、浏览器 profile、数据库或导出稿件写进源码、示例、截图和提交记录。发布前检查 `git status --short`、`git diff --cached` 和密钥扫描结果。`.gitignore` 对已跟踪文件无效；凭据一旦泄露应立即在供应商侧撤销并更换。
